"""What ``POST /hub/imports/`` accepts (card P4-1a). Every key is known, every value is checked; a refusal names the
place, never what was sent.

The patterns of repository ids, revisions, configs, splits, column names and record keys are those of
``hub-contract.json``, so what Django accepts is what hub-io accepts.
"""

import re
import secrets

import jsonschema

from dataset.document_records import MAX_KEYS
from utils.constants import OFFERED_LANG_CHOICES

from . import contract, limits
from .models import HubImportJob

_ALWAYS = ("dataset_instance_id", "kind", "repo_id")
#: the keys a body of each kind must have; ``revision`` is allowed in all of them
_REQUIRED = {
    HubImportJob.INSPECT: _ALWAYS,
    HubImportJob.PREVIEW: _ALWAYS + ("config", "split"),
    HubImportJob.IMPORT: _ALWAYS + ("config", "split", "mapping", "options"),
}
MODES = ("head", "random", "spread")
FILTER_OPS = ("min", "max", "len_min", "len_max", "equals")
MAX_FILTERS = 10
MAX_BLOCK_SIZE = 1000
DEFAULT_BLOCK_SIZE = 100
#: the blocks a small `spread` sample is made of, when no block size is asked for
SPREAD_BLOCKS = 10
#: where an import reads: the dataset viewer (the default), or the repository's own data files
SOURCES = ("viewer", "files")
MAX_NEAR_DISTANCE = 6
DEFAULT_NEAR_DISTANCE = 3
#: the largest integer every JSON reader keeps exact
MAX_NUMBER = 2**53 - 1
MAX_EQUALS_LENGTH = 1000
#: the key the primary text is stored under, which exact de-duplication hashes
TEXT_KEY = "text"
#: the languages a new import may be given
LANGUAGES = frozenset(code for code, _ in OFFERED_LANG_CHOICES)
_COMMIT = re.compile("[0-9a-fA-F]{40}")

# NUL and unpaired surrogates: Postgres refuses them in text and in JSON
_UNSTORABLE = re.compile("[\x00\ud800-\udfff]")

_DEFS = contract.load()["$defs"]
_SCHEMAS = {
    name: jsonschema.Draft7Validator({"$defs": _DEFS, **_DEFS[name]})
    for name in ("repo_id", "revision", "config", "split", "name", "record_key", "file_path")
}
MAX_FILES = _DEFS["fetch_spec"]["properties"]["files"]["maxItems"]


class Refused(ValueError):
    """The body is refused; the message is for the caller and quotes nothing of theirs."""


def _fits(definition, value):
    return _SCHEMAS[definition].is_valid(value)


def _need(ok, message):
    if not ok:
        raise Refused(message)


def _integer(value, lowest, highest):
    # not isinstance: true is not a number here, and neither is 10.0
    return type(value) is int and lowest <= value <= highest


def _only_keys(value, allowed, where):
    _need(isinstance(value, dict), "%s must be an object." % where)
    _need(set(value) <= set(allowed), "%s has a key that is not known." % where)


def _storable(value):
    if isinstance(value, str):
        return not _UNSTORABLE.search(value)
    if isinstance(value, dict):
        return all(_storable(k) and _storable(v) for k, v in value.items())
    if isinstance(value, list):
        return all(_storable(v) for v in value)
    return True


def clean(data):
    """The accepted body as ``{kind, repo_id, revision, config, split, mapping, options}``. The dataset is checked by
    the view, before this."""
    _need(_storable(data), "The request has a character that cannot be stored.")
    kind = data.get("kind")
    _need(
        isinstance(kind, str) and kind in HubImportJob.KINDS,
        "kind must be inspect, preview or import.",
    )
    required = _REQUIRED[kind]
    options = data.get("options")
    if kind == HubImportJob.IMPORT and isinstance(options, dict) and options.get("source") == "files":
        # files have no config and no split
        required = tuple(key for key in required if key not in ("config", "split"))
    _only_keys(data, required + ("revision",), "The request")
    missing = [key for key in required if key not in data]
    _need(not missing, "Missing: %s." % ", ".join(missing))

    _need(_fits("repo_id", data["repo_id"]), "repo_id must be written as owner/name.")
    cleaned = {
        "kind": kind,
        "repo_id": data["repo_id"],
        "revision": "",
        "config": "",
        "split": "",
        "mapping": {},
        "options": {},
    }
    if "revision" in data:
        _need(
            _fits("revision", data["revision"]),
            "revision is not a branch, tag or commit.",
        )
        cleaned["revision"] = data["revision"]
        # a commit is written in small letters, as Hugging Face answers it
        if _COMMIT.fullmatch(cleaned["revision"]):
            cleaned["revision"] = cleaned["revision"].lower()
    for key in ("config", "split"):
        if key in required:
            _need(_fits(key, data[key]), "%s is not a %s name." % (key, key))
            cleaned[key] = data[key]
    if kind == HubImportJob.IMPORT:
        cleaned["mapping"] = _mapping(data["mapping"])
        cleaned["options"] = _options(data["options"])
    return cleaned


def _mapping(value):
    _only_keys(
        value,
        ("columns", "text_column", "external_id_column", "language"),
        "mapping",
    )
    for key in ("columns", "text_column", "language"):
        _need(key in value, "mapping needs %s." % key)
    columns = value["columns"]
    _need(
        isinstance(columns, dict) and 1 <= len(columns) <= MAX_KEYS,
        "mapping.columns must name 1 to %d columns." % MAX_KEYS,
    )
    _need(
        all(_fits("name", source) for source in columns),
        "mapping.columns has a column name that cannot be used.",
    )
    _need(
        all(_fits("record_key", key) for key in columns.values()),
        "A key must start with a small letter and hold only a-z, 0-9 and _.",
    )
    _need(
        len(set(columns.values())) == len(columns),
        "Two columns cannot have the same key.",
    )
    text_column = value["text_column"]
    _need(
        isinstance(text_column, str) and columns.get(text_column) == TEXT_KEY,
        "mapping.text_column must be a mapped column with the key %s." % TEXT_KEY,
    )
    language = value["language"]
    _need(
        isinstance(language, str) and language in LANGUAGES,
        "mapping.language is not a language of the platform.",
    )
    if "external_id_column" in value:
        _need(
            _fits("name", value["external_id_column"]),
            "mapping.external_id_column is not a column name.",
        )
    return dict(value)


def _default_block_size(row_cap, filters):
    """A sample smaller than ``SPREAD_BLOCKS`` whole blocks is made of smaller ones, so that `spread` still takes it
    from that many places and not from one. Not with a filter: the calls of a job are limited, and small blocks would
    look at less of the split."""
    if filters:
        return DEFAULT_BLOCK_SIZE
    return min(DEFAULT_BLOCK_SIZE, -(-row_cap // SPREAD_BLOCKS))


def _options(value):
    _only_keys(
        value,
        (
            "row_cap",
            "mode",
            "seed",
            "block_size",
            "filters",
            "dedupe",
            "license_acknowledged",
            "source",
            "files",
        ),
        "options",
    )
    source = value.get("source", "viewer")
    _need(isinstance(source, str) and source in SOURCES, "options.source must be viewer or files.")
    files = _files(value) if source == "files" else None
    _need(source == "files" or "files" not in value, "options.files needs options.source files.")
    _need(
        value.get("license_acknowledged") is True,
        "Acknowledge the licence of the source (options.license_acknowledged) to import.",
    )
    row_cap = value.get("row_cap", limits.default_rows())
    _need(
        _integer(row_cap, 1, limits.max_rows()),
        "options.row_cap must be a whole number from 1 to %d." % limits.max_rows(),
    )
    mode = value.get("mode", "spread" if files is None else "head")
    _need(
        isinstance(mode, str) and mode in MODES,
        "options.mode must be head, random or spread.",
    )
    # only a row of a Parquet file can be reached by its number
    _need(
        files is None or mode == "head" or all(path.endswith(".parquet") for path in files),
        "Files are read from their start unless all of them are Parquet: options.mode must be head.",
    )
    seed = value["seed"] if "seed" in value else secrets.randbelow(2**31)
    _need(_integer(seed, 0, MAX_NUMBER), "options.seed must be a whole number from 0.")
    filters = value.get("filters", [])
    _need(
        isinstance(filters, list) and len(filters) <= MAX_FILTERS,
        "options.filters must be a list of at most %d." % MAX_FILTERS,
    )
    for entry in filters:
        _filter(entry)
    block_size = value.get("block_size", _default_block_size(row_cap, filters))
    _need(
        _integer(block_size, 1, MAX_BLOCK_SIZE),
        "options.block_size must be a whole number from 1 to %d." % MAX_BLOCK_SIZE,
    )
    made = {
        "row_cap": row_cap,
        "mode": mode,
        "seed": seed,
        "block_size": block_size,
        "filters": filters,
        "dedupe": _dedupe(value.get("dedupe", {})),
        "license_acknowledged": True,
    }
    if files is not None:
        made.update(source=source, files=files)
    return made


def _files(value):
    files = value.get("files")
    _need(
        isinstance(files, list) and 1 <= len(files) <= MAX_FILES,
        "options.files must name 1 to %d files." % MAX_FILES,
    )
    _need(all(_fits("file_path", path) for path in files), "options.files has a path that cannot be read.")
    _need(len(set(files)) == len(files), "options.files names a file twice.")
    return files


def _filter(entry):
    keys = ("column", "op", "value")
    _only_keys(entry, keys, "A filter")
    _need(all(key in entry for key in keys), "A filter needs column, op and value.")
    op, value = entry["op"], entry["value"]
    _need(_fits("name", entry["column"]), "A filter has no usable column name.")
    _need(isinstance(op, str) and op in FILTER_OPS, "A filter has an unknown op.")
    number = type(value) in (int, float) and abs(value) <= MAX_NUMBER
    if op in ("min", "max"):
        _need(number, "A %s filter needs a number." % op)
    elif op in ("len_min", "len_max"):
        _need(_integer(value, 0, MAX_NUMBER), "A %s filter needs a whole number." % op)
    else:
        _need(
            number or (isinstance(value, str) and len(value) <= MAX_EQUALS_LENGTH),
            "An equals filter needs a number or a text of at most %d characters."
            % MAX_EQUALS_LENGTH,
        )


def _dedupe(value):
    _only_keys(value, ("exact", "near", "near_distance"), "options.dedupe")
    exact = value.get("exact", True)
    near = value.get("near", False)
    distance = value.get("near_distance", DEFAULT_NEAR_DISTANCE)
    _need(
        type(exact) is bool and type(near) is bool,
        "options.dedupe.exact and .near must be true or false.",
    )
    _need(
        _integer(distance, 0, MAX_NEAR_DISTANCE),
        "options.dedupe.near_distance must be from 0 to %d." % MAX_NEAR_DISTANCE,
    )
    return {"exact": exact, "near": near, "near_distance": distance}
