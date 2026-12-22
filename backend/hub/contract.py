"""The messages between Django and hub-io, the Django side of hubio/hubio/contract.py.

`hub-contract.json` here is a copy of the file at the repository root (the image is built from ./backend); a test keeps
the two identical. This side validates with draft 7, the newest jsonschema 3.2 has; a test keeps the contract to
keywords both sides apply.
"""

import json
from pathlib import Path

import jsonschema

PATH = Path(__file__).resolve().parent / "hub-contract.json"


class ContractError(ValueError):
    """A message the contract does not allow. It names the place, never the value."""


def load():
    with PATH.open(encoding="utf-8") as handle:
        return json.load(handle)


_CONTRACT = load()
VERSION = _CONTRACT["version"]
QUEUES = _CONTRACT["queues"]
REDIS_KEYS = _CONTRACT["redis_keys"]
HEARTBEAT_TTL = _CONTRACT["heartbeat_ttl_seconds"]
MAX_ROWS_PER_CHUNK = _CONTRACT["job_files"]["max_rows_per_chunk"]
CHUNK_NAME = _CONTRACT["job_files"]["chunk"]
TO_HUBIO = _CONTRACT["to_hubio"]
TO_DJANGO = _CONTRACT["to_django"]

_VALIDATORS = {
    name: [
        (argument["name"], jsonschema.Draft7Validator({"$defs": _CONTRACT["$defs"], **argument["schema"]}))
        for argument in task["args"]
    ]
    for name, task in {**TO_HUBIO, **TO_DJANGO}.items()
}


def validate(name, args):
    """Raise ContractError unless `args` are the positional arguments of the task `name`."""
    if name not in _VALIDATORS:
        raise ContractError(f"unknown task {name!r}")
    expected = _VALIDATORS[name]
    if len(args) != len(expected):
        raise ContractError(f"{name} takes {len(expected)} arguments, got {len(args)}")
    for (argument, validator), value in zip(expected, args):
        error = next(validator.iter_errors(value), None)
        if error is not None:
            place = ".".join([argument] + [str(step) for step in error.absolute_path])
            raise ContractError(f"{name}: {place} does not pass {error.validator!r}")
