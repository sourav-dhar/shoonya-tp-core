"""The ready-made schemas of design spec B.12, stored as JSON files in the ``presets/`` folder next to this module.

A preset file is an ordinary schema document, the same JSON an owner could send: ``preset_schema`` runs it through the
validator like any other, so a preset the validator would refuse fails here (and in its test) and never reaches a
project. The preset id is the file name without ``.json``; the set of ids is read from the folder once, so an id that
is not a file cannot be asked for (no path is ever built from a caller's text).

Option codes are English snake case and labels are English; owners add Bengali, Chakma or Kokborok labels in the
builder.

Pure Python, no Django.
"""

import copy
import json
from functools import lru_cache
from pathlib import Path

from .spec import parse_schema

PRESETS_DIR = Path(__file__).resolve().parent / "presets"

#: the ids of the preset files, in alphabetical order
_IDS = tuple(sorted(path.stem for path in PRESETS_DIR.glob("*.json")))


def preset_ids():
    return list(_IDS)


@lru_cache(maxsize=None)
def _raw(preset_id):
    with open(PRESETS_DIR / (preset_id + ".json"), encoding="utf-8") as handle:
        return json.load(handle)


def _known(preset_id):
    if type(preset_id) is not str or preset_id not in _IDS:
        raise KeyError("There is no preset with this id.")
    return preset_id


def preset_json(preset_id):
    """A copy of the preset's schema document (what an owner would send)."""
    return copy.deepcopy(_raw(_known(preset_id)))


@lru_cache(maxsize=None)
def _schema(preset_id):
    return parse_schema(_raw(preset_id))


def preset_schema(preset_id):
    """The preset parsed by the validator (an immutable ``Schema``, safe to share)."""
    return _schema(_known(preset_id))


def preset_summaries():
    """What a picker shows for each preset, in id order."""
    result = []
    for preset_id in _IDS:
        schema = preset_schema(preset_id)
        result.append(
            {
                "id": preset_id,
                "title": schema.title,
                "instructions": schema.instructions,
                "question_count": len(schema.questions),
                "field_names": [field.name for field in schema.fields],
            }
        )
    return result
