"""The columns of a dataset as the rest of the platform sees them, from the viewer's `features`.

* A label number (ClassLabel) becomes its name; -1, how `datasets` writes "no label", becomes empty.
* One level of nested columns is flattened: a struct or a Translation `translation` with `en` becomes
  `translation_en`. Anything nested deeper stays one column of JSON text.
* A name that is taken gets a suffix (`_2`, `_3`, ...). Columns the dataset already has keep their names.

The names depend on `features` alone, never on the rows, so a preview and a later fetch of the same commit agree.
The strings of a row are not cleaned or cut here: that is for whoever writes them on.
"""

import json
import re
from dataclasses import dataclass

# the most columns a preview or a mapping holds (hub-contract.json)
MAX_COLUMNS = 200
MAX_NAME = 200
MAX_TYPE = 200

CONTROL = re.compile("[\x00-\x1f\x7f]")
SURROGATE = re.compile("[\ud800-\udfff]")
LISTS = ("List", "LargeList", "Sequence")
STRING = {"_type": "Value", "dtype": "string"}


@dataclass(frozen=True)
class Column:
    name: str
    source: str  # the column of the dataset it is read from
    child: object  # the key inside that column, or None
    feature: object

    @property
    def type(self):
        kind = _kind(self.feature)
        if kind == "Value":
            text = str(self.feature.get("dtype"))
        elif kind == "ClassLabel":
            text = "class_label"
        elif kind in LISTS:
            text = "list"
        elif kind:
            text = kind.lower()
        else:
            text = "list" if isinstance(self.feature, list) else "struct"
        return SURROGATE.sub("�", text)[:MAX_TYPE]


def _kind(feature):
    """The `_type` of a feature; None for a struct (a plain object, whose own field may be named `_type`)."""
    kind = feature.get("_type") if isinstance(feature, dict) else None
    return kind if isinstance(kind, str) else None


def _children(feature):
    """The fields of a nested feature as (name, feature), or None when it is not one."""
    if not isinstance(feature, dict):
        return None
    kind = _kind(feature)
    if kind is None:
        return list(feature.items())
    if kind == "Translation":
        return [(language, STRING) for language in feature["languages"]]
    if kind == "TranslationVariableLanguages":
        return [(name, {"_type": "List", "feature": STRING}) for name in ("language", "translation")]
    # the older Sequence of a struct: its value is a struct of lists
    inner = feature.get("feature")
    if kind == "Sequence" and isinstance(inner, dict) and _kind(inner) is None:
        return [(name, {"_type": "Sequence", "feature": value}) for name, value in inner.items()]
    return None


def _clean_name(name):
    if not isinstance(name, str):
        raise TypeError("a column name is not a string")
    return SURROGATE.sub("�", CONTROL.sub("_", name))[:MAX_NAME] or "column"


def _free(name, taken):
    candidate, number = name, 1
    while candidate in taken:
        number += 1
        suffix = f"_{number}"
        candidate = name[: MAX_NAME - len(suffix)] + suffix
    taken.add(candidate)
    return candidate


def plan(features):
    """The `Column`s of `features` (the viewer's list of {name, type}), in the order of the dataset."""
    # cut before the names are worked out: what a stranger sends does not set how long that takes
    features = features[:MAX_COLUMNS]
    entries, width = [], len(features)
    for described in features:
        source, feature = described["name"], described["type"]
        children = _children(feature)
        # a struct so wide that it would push other columns out stays one column
        if children and width + len(children) - 1 <= MAX_COLUMNS:
            width += len(children) - 1
            entries.extend((f"{source}_{child}", source, child, inner) for child, inner in children)
        else:
            entries.append((source, source, None, feature))
    taken, names = set(), {}
    # the dataset's own columns first: a flattened one gives way to them
    for flattened in (False, True):
        for index, (name, _, child, _) in enumerate(entries):
            if (child is not None) == flattened:
                names[index] = _free(_clean_name(name), taken)
    return [Column(names[i], source, child, feature) for i, (_, source, child, feature) in enumerate(entries)]


def _named(value, feature):
    """`value` with the label numbers in it replaced by their names."""
    if _kind(feature) == "ClassLabel":
        names = feature.get("names")
        if type(value) is int and isinstance(names, list):
            if value == -1:
                return None
            if 0 <= value < len(names):
                return str(names[value])
        return value
    if isinstance(value, list):
        if isinstance(feature, list):
            inner = feature[0] if feature else None
        else:
            inner = feature.get("feature") if _kind(feature) in LISTS else None
        return [_named(item, inner) for item in value]
    if isinstance(value, dict):
        children = dict(_children(feature) or ())
        return {key: _named(item, children.get(key)) for key, item in value.items()}
    return value


def flatten(planned, row):
    """One row of the dataset as {column name: None, bool, number or string}."""
    if not isinstance(row, dict):
        raise TypeError("a row is not an object")
    flat = {}
    for column in planned:
        value = row.get(column.source)
        if column.child is not None:
            value = value.get(column.child) if isinstance(value, dict) else None
        value = _named(value, column.feature)
        if isinstance(value, (dict, list)):
            value = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        flat[column.name] = value
    return flat
