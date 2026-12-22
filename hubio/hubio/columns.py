"""The columns of a dataset as the rest of the platform sees them, from the viewer's `features`.

* A label number (ClassLabel) becomes its name; -1, how `datasets` writes "no label", becomes empty.
* One level of nested columns is flattened: a struct or a Translation `translation` with `en` becomes
  `translation_en`. Anything nested deeper stays one column of JSON text.
* A name that is taken gets a suffix (`_2`, `_3`, ...). Columns the dataset already has keep their names.

The names depend on `features` alone, never on the rows, so a preview and a later fetch of the same commit agree.
The strings of a row are not cleaned or cut here: that is for whoever writes them on.

Both are sent by a stranger. A name is cut before it is copied anywhere, what a feature holds is worked out once, and
one row may only grow so far (`RowTooLarge`): a label name is repeated for every number that stands for it.
"""

import json
import re
from dataclasses import dataclass

# the most columns a preview or a mapping holds (hub-contract.json)
MAX_COLUMNS = 200
MAX_NAME = 200
MAX_TYPE = 200
# one row: the values in it, nested ones included, and the characters of its strings, label names and keys
MAX_ROW_ITEMS = 200_000
MAX_ROW_CHARS = 8 * 1024**2

CONTROL = re.compile("[\x00-\x1f\x7f]")
SURROGATE = re.compile("[\ud800-\udfff]")
LISTS = ("List", "LargeList", "Sequence")
STRING = {"_type": "Value", "dtype": "string"}


class RowTooLarge(ValueError):
    """One row holds, or would become, more than `MAX_ROW_ITEMS` values or `MAX_ROW_CHARS` characters."""


@dataclass(frozen=True)
class Shape:
    """What a feature says about its values, as far as `flatten` needs it."""

    labels: object = None  # the names of a ClassLabel
    item: object = None  # the Shape of the items of a list
    fields: object = None  # {key: Shape} of a nested value


PLAIN = Shape()


@dataclass(frozen=True)
class Column:
    name: str
    source: str  # the column of the dataset it is read from
    child: object  # the key inside that column, or None
    feature: object
    shape: Shape

    @property
    def type(self):
        kind = _kind(self.feature)
        if kind == "Value":
            text = str(self.feature.get("dtype"))[:MAX_TYPE]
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
    return SURROGATE.sub("�", CONTROL.sub("_", name[:MAX_NAME])) or "column"


def _free(name, taken):
    candidate, number = name, 1
    while candidate in taken:
        number += 1
        suffix = f"_{number}"
        candidate = name[: MAX_NAME - len(suffix)] + suffix
    taken.add(candidate)
    return candidate


def _shape(feature):
    if isinstance(feature, list):
        return Shape(item=_shape(feature[0])) if feature else PLAIN
    if not isinstance(feature, dict):
        return PLAIN
    kind = _kind(feature)
    if kind == "ClassLabel":
        names = feature.get("names")
        if not isinstance(names, list):
            return PLAIN
        return Shape(labels=tuple(CONTROL.sub("_", str(name)[:MAX_NAME]) for name in names))
    if kind in LISTS:
        inner = feature.get("feature")
        item = _shape(inner)
        # the older Sequence of a struct: its value is a struct of lists. The shapes are shared, not worked out again:
        # that would double with every level
        fields = None
        if kind == "Sequence" and isinstance(inner, dict) and _kind(inner) is None:
            fields = {name: Shape(item=shape) for name, shape in item.fields.items()}
        return Shape(item=item, fields=fields)
    children = _children(feature)
    if children is None:
        return PLAIN
    return Shape(fields={name: _shape(inner) for name, inner in children})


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
            # cut before they are joined: one long name would be copied into every child
            prefix = _clean_name(source)
            entries.extend((f"{prefix}_{_clean_name(child)}", source, child, inner) for child, inner in children)
        else:
            entries.append((source, source, None, feature))
    taken, names = set(), {}
    # the dataset's own columns first: a flattened one gives way to them
    for flattened in (False, True):
        for index, (name, _, child, _) in enumerate(entries):
            if (child is not None) == flattened:
                names[index] = _free(_clean_name(name), taken)
    return [
        Column(names[i], source, child, feature, _shape(feature))
        for i, (_, source, child, feature) in enumerate(entries)
    ]


class _Budget:
    def __init__(self):
        self.items, self.chars = MAX_ROW_ITEMS, MAX_ROW_CHARS

    def spend(self, chars):
        self.items -= 1
        self.chars -= chars
        if self.items < 0 or self.chars < 0:
            raise RowTooLarge("a row is too large")


def _named(value, shape, budget):
    """A copy of `value` with the label numbers in it replaced by their names, within the budget of the row."""
    if shape.labels is not None and type(value) is int:
        if value == -1:
            value = None
        elif 0 <= value < len(shape.labels):
            value = shape.labels[value]
    if isinstance(value, str):
        budget.spend(len(value))
        return value
    budget.spend(8)
    if isinstance(value, list):
        item = shape.item or PLAIN
        return [_named(entry, item, budget) for entry in value]
    if isinstance(value, dict):
        fields = shape.fields or {}
        named = {}
        for key, entry in value.items():
            budget.spend(len(key))
            named[key] = _named(entry, fields.get(key, PLAIN), budget)
        return named
    return value


def flatten(planned, row):
    """One row of the dataset as {column name: None, bool, number or string}; `RowTooLarge` when it is too much."""
    if not isinstance(row, dict):
        raise TypeError("a row is not an object")
    flat, budget = {}, _Budget()
    for column in planned:
        value = row.get(column.source)
        if column.child is not None:
            value = value.get(column.child) if isinstance(value, dict) else None
        value = _named(value, column.shape, budget)
        if isinstance(value, (dict, list)):
            value = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        flat[column.name] = value
    return flat
